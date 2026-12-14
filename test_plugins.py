# SPDX-License-Identifier: AGPL-3.0-only
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import nostr_sdk as ns

import nostr_bot
import plugin_runner
import totp_util


ROOT = Path(__file__).resolve().parent
BITAXE_PLUGIN = ROOT / "plugins" / "bitaxe" / "bitaxe_plugin.py"
INBOX_PLUGIN = ROOT / "plugins" / "inbox-note" / "inbox_note.py"
SERVICE_PLUGIN = ROOT / "plugins" / "service-toggle" / "service_toggle.py"


class PluginLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.dummy_bin = self.root / "dummy_plugin.py"
        self.dummy_bin.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        self.dummy_bin.chmod(0o755)

    def test_missing_config_returns_empty(self) -> None:
        specs, triggers = plugin_runner.load_plugins_config(self.root / "missing.json")
        self.assertEqual(specs, [])
        self.assertEqual(triggers, {})

    def test_rejects_reserved_trigger(self) -> None:
        cfg = self.root / "plugins.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "name": "bad",
                            "triggers": ["status"],
                            "command": [str(self.dummy_bin)],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            plugin_runner.load_plugins_config(cfg)

    def test_rejects_non_absolute_executable(self) -> None:
        cfg = self.root / "plugins.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "name": "bad",
                            "triggers": ["demo"],
                            "command": ["relative_script.py"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            plugin_runner.load_plugins_config(cfg)

    def test_plugin_subprocess_does_not_receive_bridge_secrets(self) -> None:
        inspector = self.root / "env_check.py"
        inspector.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "leaked = [k for k in ('NOSTR_BOT_NSEC', 'NOSTR_ADMIN_TOTP_SECRET') if k in os.environ]\n"
            "print(json.dumps({'response': f'leaked={leaked} args={req[\"args\"]}'}))\n",
            encoding="utf-8",
        )
        inspector.chmod(0o755)
        spec = plugin_runner.PluginSpec(
            name="envcheck",
            triggers=("envcheck",),
            command=(str(inspector),),
        )
        with patch.dict(
            os.environ,
            {
                "NOSTR_BOT_NSEC": "nsec1dummysecret",
                "NOSTR_ADMIN_TOTP_SECRET": "JBSWY3DPEHPK3PXP",
            },
            clear=False,
        ):
            resp, err = plugin_runner.run_plugin_sync(spec, trigger="envcheck", args="hi")
        self.assertIsNone(err)
        self.assertEqual(resp, "leaked=[] args=hi")


class BridgePluginDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.bot_keys = ns.Keys.generate()
        self.owner_keys = ns.Keys.generate()
        self.inbox_file = self.root / "inbox.md"
        self.fake_systemctl = self.root / "systemctl"
        self.fake_systemctl.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if 'is-active' in sys.argv:\n"
            "    print('active')\n"
            "    raise SystemExit(0)\n"
            "print('ok')\n",
            encoding="utf-8",
        )
        self.fake_systemctl.chmod(0o755)

        self.plugins_cfg = self.root / "plugins.json"
        self.plugins_cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "name": "inbox-note",
                            "triggers": ["note", "/note"],
                            "command": [str(INBOX_PLUGIN), "--file", str(self.inbox_file)],
                            "requires_totp": False,
                            "timeout_seconds": 10,
                        },
                        {
                            "name": "service-toggle",
                            "triggers": ["svc", "/svc"],
                            "command": [
                                str(SERVICE_PLUGIN),
                                "--allow-service",
                                "snowflake-proxy.service",
                                "--systemctl-bin",
                                str(self.fake_systemctl),
                            ],
                            "requires_totp": True,
                            "timeout_seconds": 10,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        for p in (
            patch.object(nostr_bot, "IDEMPOTENCY_DB_FILE", self.root / "idempotency.sqlite3"),
            patch.object(nostr_bot, "BOT_STATE_FILE", self.root / "state.json"),
            patch.object(nostr_bot, "PLUGINS_CONFIG_FILE", self.plugins_cfg),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _make_bot(self) -> nostr_bot.NostrAgentBridge:
        owner_hex = self.owner_keys.public_key().to_hex()
        return nostr_bot.NostrAgentBridge(
            keys=self.bot_keys,
            allowed_pubkeys={owner_hex},
            relays=["wss://nos.lol"],
            bot_name="Plugin Test Bot",
            owner_pubkey=owner_hex,
        )

    async def test_non_totp_plugin_runs_and_deduplicates_by_request_id(self) -> None:
        bot = self._make_bot()
        owner_pk = self.owner_keys.public_key()
        with (
            patch.object(bot, "send_reply", new_callable=AsyncMock) as reply_mock,
            patch.object(bot, "handle_agent_prompt", new_callable=AsyncMock) as agent_mock,
        ):
            await bot.handle_command(owner_pk, "note Buy oat milk", "nip17", request_id="nostr-req-1")
            await bot.handle_command(owner_pk, "note Buy oat milk", "nip17", request_id="nostr-req-1")
            await bot.handle_command(owner_pk, "note list", "nip17", request_id="nostr-req-2")
        agent_mock.assert_not_called()
        self.assertIn("Saved to inbox.md", reply_mock.await_args_list[0].args[1])
        self.assertIn("duplicate request ignored", reply_mock.await_args_list[1].args[1])
        self.assertIn("Buy oat milk", reply_mock.await_args_list[2].args[1])
        self.assertEqual(len(self.inbox_file.read_text(encoding="utf-8").splitlines()), 1)

    async def test_totp_plugin_requires_valid_2fa_before_execution(self) -> None:
        bot = self._make_bot()
        owner_pk = self.owner_keys.public_key()
        secret = totp_util.generate_base32_secret()
        code = totp_util.totp_at(secret, int(time.time() // nostr_bot.ADMIN_TOTP_PERIOD))
        with (
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": secret}, clear=False),
            patch.object(bot, "send_reply", new_callable=AsyncMock) as reply_mock,
            patch.object(bot, "handle_agent_prompt", new_callable=AsyncMock) as agent_mock,
        ):
            await bot.handle_command(
                owner_pk,
                "svc start snowflake-proxy.service",
                "nip17",
                request_id="nostr-svc-1",
            )
            self.assertIn("requires 2FA approval", reply_mock.await_args_list[0].args[1])
            await bot.handle_command(owner_pk, code, "nip17", request_id="nostr-svc-2")
        agent_mock.assert_not_called()
        self.assertIn("start succeeded", reply_mock.await_args_list[1].args[1])

    def test_service_toggle_rejects_unallowlisted_service_and_unapproved_start(self) -> None:
        proc1 = subprocess.run(
            [
                sys.executable,
                str(SERVICE_PLUGIN),
                "--allow-service",
                "snowflake-proxy.service",
                "--systemctl-bin",
                str(self.fake_systemctl),
            ],
            input=json.dumps({"trigger": "svc", "args": "start sshd.service", "admin_approved": True}),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertIn("not allowlisted", json.loads(proc1.stdout)["error"])

        proc2 = subprocess.run(
            [
                sys.executable,
                str(SERVICE_PLUGIN),
                "--allow-service",
                "snowflake-proxy.service",
                "--systemctl-bin",
                str(self.fake_systemctl),
            ],
            input=json.dumps({"trigger": "svc", "args": "start snowflake-proxy.service", "admin_approved": False}),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertIn("requires TOTP approval", json.loads(proc2.stdout)["error"])

    async def test_totp_plugins_enable_and_disable_live_from_catalog(self) -> None:
        fresh_plugins_cfg = self.root / "fresh_plugins.json"
        secret = totp_util.generate_base32_secret()
        step_now = int(time.time() // nostr_bot.ADMIN_TOTP_PERIOD)
        code1 = totp_util.totp_at(secret, step_now)
        code2 = totp_util.totp_at(secret, step_now + 1)

        with (
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": secret}, clear=False),
            patch.object(nostr_bot, "PLUGINS_CONFIG_FILE", fresh_plugins_cfg),
            patch.object(nostr_bot, "PLUGINS_INSTALL_DIR", ROOT / "plugins"),
            patch.object(nostr_bot, "STATE_DIR", self.root),
        ):
            bot = self._make_bot()
            owner_pk = self.owner_keys.public_key()
            with patch.object(bot, "send_reply", new_callable=AsyncMock) as reply_mock:
                await bot.handle_command(owner_pk, "plugins available", "nip17", request_id="r0")
                self.assertIn("inbox-note [available]", reply_mock.await_args_list[-1].args[1])

                await bot.handle_command(owner_pk, "plugin help", "nip17", request_id="r0b")
                self.assertIn("Plugin commands:", reply_mock.await_args_list[-1].args[1])

                await bot.handle_command(owner_pk, "plugins enable inbox-note", "nip17", request_id="r1")
                self.assertIn("Confirm plugin change with 2FA", reply_mock.await_args_list[-1].args[1])

                await bot.handle_command(owner_pk, code1, "nip17", request_id="r2")
                self.assertIn("enabled and loaded live", reply_mock.await_args_list[-1].args[1])
                self.assertIn("note", bot.plugin_triggers)

                # Immediately usable without restart
                await bot.handle_command(owner_pk, "note Live enabled!", "nip17", request_id="r3")
                self.assertIn("Saved to inbox.md", reply_mock.await_args_list[-1].args[1])

                # Disable live with next TOTP step
                await bot.handle_command(owner_pk, "plugins disable inbox-note", "nip17", request_id="r4")
                self.assertIn("Confirm plugin change with 2FA", reply_mock.await_args_list[-1].args[1])
                await bot.handle_command(owner_pk, code2, "nip17", request_id="r5")
                self.assertIn("disabled and unloaded live", reply_mock.await_args_list[-1].args[1])
                self.assertNotIn("note", bot.plugin_triggers)


class BitaxePluginTests(unittest.TestCase):
    def test_rejects_public_and_link_local_hosts(self) -> None:
        for bad_ip in ("8.8.8.8", "169.254.169.254", "127.0.0.1"):
            proc = subprocess.run(
                [sys.executable, str(BITAXE_PLUGIN), "--host", bad_ip],
                input=json.dumps({"trigger": "bitaxe", "args": "status", "admin_approved": False}),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertIn("private LAN IPv4", json.loads(proc.stdout)["error"])

    def test_restart_requires_totp_approval(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BITAXE_PLUGIN), "--host", "192.168.1.50"],
            input=json.dumps({"trigger": "bitaxe", "args": "restart", "admin_approved": False}),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertIn("requires TOTP approval", json.loads(proc.stdout)["error"])

    def test_format_status_includes_efficiency_and_temp_warning(self) -> None:
        sys.path.insert(0, str(BITAXE_PLUGIN.parent))
        try:
            import bitaxe_plugin
        finally:
            sys.path.pop(0)
        text = bitaxe_plugin.format_status(
            "192.168.1.50",
            {
                "hostname": "bitaxe-gamma",
                "ASICModel": "BM1370",
                "version": "v2.6.0",
                "hashRate": 1200.0,
                "power": 18.0,
                "temp": 66.5,
                "vrTemp": 61.0,
                "fanrpm": 4200,
                "sharesAccepted": 150,
                "sharesRejected": 1,
                "bestDiff": "1.4G",
                "uptimeSeconds": 90061,
            },
        )
        self.assertIn("bitaxe-gamma (BM1370, AxeOS v2.6.0)", text)
        self.assertIn("1.20 TH/s", text)
        self.assertIn("15.0 J/TH", text)
        self.assertIn("High ASIC temp: 66.5°C", text)
        self.assertIn("1d 1h 1m", text)

    def test_plugin_requires_totp_subcommand_matching(self) -> None:
        spec = plugin_runner.PluginSpec(
            name="service-toggle",
            triggers=("svc",),
            command=(str(SERVICE_PLUGIN),),
            requires_totp=False,
            totp_subcommands=("start", "stop", "restart"),
        )
        self.assertFalse(plugin_runner.plugin_requires_totp(spec, "list"))
        self.assertFalse(plugin_runner.plugin_requires_totp(spec, "status snowflake-proxy.service"))
        self.assertTrue(plugin_runner.plugin_requires_totp(spec, "start snowflake-proxy.service"))
        self.assertTrue(plugin_runner.plugin_requires_totp(spec, "RESTART snowflake-proxy.service"))


class CompatibilityContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_plugin_envelope_includes_protocol_version_1(self) -> None:
        probe = self.root / "probe.py"
        probe.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "print(json.dumps({'response': str(req.get('protocol_version'))}))\n",
            encoding="utf-8",
        )
        probe.chmod(0o755)
        spec = plugin_runner.PluginSpec(name="probe", triggers=("probe",), command=(str(probe),))
        resp, err = plugin_runner.run_plugin_sync(spec, trigger="probe", args="")
        self.assertIsNone(err)
        self.assertEqual(resp, "1")

    def test_user_plugin_overrides_bundled_plugin_with_same_name(self) -> None:
        user_dir = self.root / "user-plugins" / "inbox-note"
        user_dir.mkdir(parents=True)
        custom_exe = user_dir / "custom_note.py"
        custom_exe.write_text("#!/usr/bin/env python3\nprint('custom')\n", encoding="utf-8")
        custom_exe.chmod(0o755)
        (user_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "inbox-note",
                    "description": "Custom override",
                    "executable": "custom_note.py",
                    "triggers": ["note"],
                }
            ),
            encoding="utf-8",
        )
        catalog = plugin_runner.discover_installed_plugins([self.root / "user-plugins", ROOT / "plugins"])
        self.assertEqual(catalog["inbox-note"]["_source"], "custom")
        self.assertEqual(catalog["inbox-note"]["_exe_path"], str(custom_exe.resolve()))
        self.assertEqual(catalog["bitaxe"]["_source"], "bundled")

    def test_resilient_loader_skips_broken_plugin_and_keeps_healthy_ones(self) -> None:
        good_exe = self.root / "good.py"
        good_exe.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        good_exe.chmod(0o755)
        cfg = self.root / "plugins.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "future_top_level_key": True,
                    "plugins": [
                        {
                            "name": "broken-wol",
                            "triggers": ["wake"],
                            "command": ["/nonexistent/path/wake.py"],
                        },
                        {
                            "name": "good-plugin",
                            "triggers": ["good"],
                            "command": [str(good_exe)],
                            "future_plugin_key": "ignored-safely",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        specs, triggers, warnings = plugin_runner.load_plugins_config_resilient(cfg)
        self.assertEqual([s.name for s in specs], ["good-plugin"])
        self.assertIn("good", triggers)
        self.assertEqual(len(warnings), 1)
        self.assertIn("broken-wol", warnings[0])

    def _make_manifest_plugin(
        self,
        base_dir: Path,
        name: str,
        triggers: list[str],
        exe_name: str = "run.py",
    ) -> Path:
        pdir = base_dir / name
        pdir.mkdir(parents=True, exist_ok=True)
        exe = pdir / exe_name
        exe.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        exe.chmod(0o755)
        (pdir / "plugin.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": name,
                    "description": f"Test plugin {name}",
                    "executable": exe_name,
                    "triggers": triggers,
                }
            ),
            encoding="utf-8",
        )
        return exe

    def test_discover_rejects_symlink_escape(self) -> None:
        outside_exe = self.root / "outside.py"
        outside_exe.write_text("#!/usr/bin/env python3\nprint('escape')\n", encoding="utf-8")
        outside_exe.chmod(0o755)

        pdir = self.root / "user-plugins" / "escape"
        pdir.mkdir(parents=True)
        (pdir / "link.py").symlink_to(outside_exe)
        (pdir / "plugin.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "escape",
                    "executable": "link.py",
                    "triggers": ["esc"],
                }
            ),
            encoding="utf-8",
        )
        catalog = plugin_runner.discover_installed_plugins(self.root / "user-plugins")
        self.assertNotIn("escape", catalog)

    def test_enable_validates_trigger_collision_and_reserved_trigger_before_writing(self) -> None:
        pdir = self.root / "user-plugins"
        self._make_manifest_plugin(pdir, "alpha", ["ping"])
        self._make_manifest_plugin(pdir, "beta", ["ping"])
        self._make_manifest_plugin(pdir, "reserved-bad", ["status"])

        cfg = self.root / "plugins.json"
        plugin_runner.enable_installed_plugin(
            "alpha",
            "",
            plugins_dir=pdir,
            config_path=cfg,
            state_dir=self.root,
        )
        before_bytes = cfg.read_text(encoding="utf-8")

        with self.assertRaises(ValueError):
            plugin_runner.enable_installed_plugin(
                "beta",
                "",
                plugins_dir=pdir,
                config_path=cfg,
                state_dir=self.root,
            )
        self.assertEqual(cfg.read_text(encoding="utf-8"), before_bytes)

        with self.assertRaises(ValueError):
            plugin_runner.enable_installed_plugin(
                "reserved-bad",
                "",
                plugins_dir=pdir,
                config_path=cfg,
                state_dir=self.root,
            )
        self.assertEqual(cfg.read_text(encoding="utf-8"), before_bytes)

    def test_enable_and_disable_succeed_despite_unrelated_stale_plugin_entry(self) -> None:
        pdir = self.root / "user-plugins"
        self._make_manifest_plugin(pdir, "alpha", ["alpha"])

        cfg = self.root / "plugins.json"
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "name": "stale-broken",
                            "triggers": ["stale"],
                            "command": ["/nonexistent/path/stale.py"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        specs, triggers = plugin_runner.enable_installed_plugin(
            "alpha",
            "",
            plugins_dir=pdir,
            config_path=cfg,
            state_dir=self.root,
        )
        self.assertEqual([s.name for s in specs], ["alpha"])
        self.assertIn("alpha", triggers)

        specs, triggers = plugin_runner.disable_plugin("alpha", config_path=cfg)
        self.assertEqual(specs, [])
        self.assertEqual(triggers, {})

    def test_service_toggle_enable_accepts_multiple_units_and_rejects_invalid(self) -> None:
        bundled_dir = Path(__file__).resolve().parent / "plugins"
        cfg = self.root / "plugins.json"

        specs, _ = plugin_runner.enable_installed_plugin(
            "service-toggle",
            "omacalc-daily.timer omacalc-daily.service omacalc-daily.timer",
            plugins_dir=bundled_dir,
            config_path=cfg,
            state_dir=self.root,
        )
        self.assertEqual(len(specs), 1)
        cmd = specs[0].command
        self.assertEqual(
            cmd[1:],
            ("--allow-service", "omacalc-daily.timer", "--allow-service", "omacalc-daily.service"),
        )

        with self.assertRaises(ValueError):
            plugin_runner.enable_installed_plugin(
                "service-toggle",
                "omacalc-daily.timer bad;unit",
                plugins_dir=bundled_dir,
                config_path=cfg,
                state_dir=self.root,
            )


class PluginCommandsListingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.bot_keys = ns.Keys.generate()
        self.owner_keys = ns.Keys.generate()
        self.inbox_file = self.root / "inbox.md"
        self.user_plugins_dir = self.root / "user-plugins"
        self.user_plugins_dir.mkdir(parents=True, exist_ok=True)

        self.live_help_bin = self.root / "live_help_plugin.py"
        self.live_help_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "if req.get('args') == 'help':\n"
            "    print(json.dumps({'response': f\"{req['trigger']} ping — live ping\\n{req['trigger']} pong — live pong\"}))\n"
            "else:\n"
            "    print(json.dumps({'response': 'ok'}))\n",
            encoding="utf-8",
        )
        self.live_help_bin.chmod(0o755)

        self.totp_only_bin = self.root / "totp_only_plugin.py"
        self.totp_only_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "raise SystemExit('must not be executed during listing')\n",
            encoding="utf-8",
        )
        self.totp_only_bin.chmod(0o755)

        self.plugins_cfg = self.root / "plugins.json"
        self.plugins_cfg.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "name": "inbox-note",
                            "triggers": ["note", "/note"],
                            "command": [str(INBOX_PLUGIN), "--file", str(self.inbox_file)],
                            "requires_totp": False,
                            "timeout_seconds": 10,
                        },
                        {
                            "name": "live-custom",
                            "triggers": ["live"],
                            "command": [str(self.live_help_bin)],
                            "requires_totp": False,
                            "timeout_seconds": 10,
                        },
                        {
                            "name": "totp-custom",
                            "triggers": ["secretcmd"],
                            "command": [str(self.totp_only_bin)],
                            "requires_totp": True,
                            "timeout_seconds": 10,
                        },
                        {
                            "name": "inline-meta",
                            "triggers": ["meta"],
                            "command": [str(self.totp_only_bin)],
                            "requires_totp": False,
                            "totp_subcommands": ["wipe"],
                            "timeout_seconds": 10,
                            "commands": [
                                {"usage": "{trigger} show", "description": "Show info"},
                                {"usage": "{trigger} wipe", "description": "Wipe data"},
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

    def _make_bot(self) -> nostr_bot.NostrAgentBridge:
        owner_hex = self.owner_keys.public_key().to_hex()
        bot = nostr_bot.NostrAgentBridge(
            self.bot_keys,
            [owner_hex],
            ["wss://relay.example"],
            "TestBot",
            owner_hex,
        )
        bot.send_reply = AsyncMock()
        return bot

    def test_parse_plugin_commands_validation(self) -> None:
        parsed = plugin_runner.parse_plugin_commands(
            [
                {"usage": "{trigger} status", "description": "Check status"},
                {"usage": "{trigger} reset", "requires_totp": True},
            ],
            "demo",
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].usage, "{trigger} status")
        self.assertTrue(parsed[1].requires_totp)

        with self.assertRaises(ValueError):
            plugin_runner.parse_plugin_commands("not-a-list", "demo")
        with self.assertRaises(ValueError):
            plugin_runner.parse_plugin_commands([{"usage": ""}], "demo")
        with self.assertRaises(ValueError):
            plugin_runner.parse_plugin_commands([{"usage": "ok", "requires_totp": "yes"}], "demo")

    async def test_plugins_commands_hybrid_active_all_and_single(self) -> None:
        with (
            patch.object(nostr_bot, "PLUGINS_CONFIG_FILE", self.plugins_cfg),
            patch.object(nostr_bot, "USER_PLUGINS_DIR", self.user_plugins_dir),
            patch.object(nostr_bot, "PLUGINS_INSTALL_DIR", ROOT / "plugins"),
            patch.dict(os.environ, {"NOSTR_LANGUAGE": "de"}, clear=False),
        ):
            bot = self._make_bot()
            sender = self.owner_keys.public_key()

            # 1) Default: active plugins (manifest + plugins.json + live help + safe 2FA fallback)
            await bot.handle_command(sender, "plugins befehle", "nip17", "cmd-active")
            reply = bot.send_reply.call_args_list[-1].args[1]
            self.assertIn("inbox-note", reply)
            self.assertIn("`note <text>`", reply)
            self.assertIn("`note list`", reply)
            self.assertIn("live-custom", reply)
            self.assertIn("live ping — live ping", reply)
            self.assertIn("totp-custom", reply)
            self.assertIn("2FA", reply)
            self.assertIn("inline-meta", reply)
            self.assertIn("`meta show` — Show info", reply)
            self.assertIn("`meta wipe` — Wipe data (2FA)", reply)
            # Disabled catalog plugin should not appear in default active listing
            self.assertNotIn("bitaxe", reply)

            # 2) All: includes active + available catalog plugins with state tags
            await bot.handle_command(sender, "plugins befehle alle", "nip17", "cmd-all")
            reply_all = bot.send_reply.call_args_list[-1].args[1]
            self.assertIn("inbox-note [aktiv]", reply_all)
            self.assertIn("bitaxe [verfügbar]", reply_all)
            self.assertIn("`bitaxe restart`", reply_all)
            self.assertIn("service-toggle [verfügbar]", reply_all)
            self.assertIn("`svc start <service>`", reply_all)

            # 3) Single plugin lookup (both catalog-only and unknown)
            await bot.handle_command(sender, "plugins commands bitaxe", "nip17", "cmd-one")
            reply_one = bot.send_reply.call_args_list[-1].args[1]
            self.assertIn("bitaxe [verfügbar]", reply_one)
            self.assertIn("`bitaxe [status]`", reply_one)
            self.assertNotIn("inbox-note", reply_one)

            await bot.handle_command(sender, "plugins commands nonexistent", "nip17", "cmd-missing")
            reply_missing = bot.send_reply.call_args_list[-1].args[1]
            self.assertIn("nonexistent", reply_missing)

    def test_extract_need_plugin_and_format_context(self) -> None:
        cleaned, req = nostr_bot.extract_need_plugin("Checking miner.\n[[NEED_PLUGIN: Bitaxe status]]")
        self.assertEqual(cleaned, "Checking miner.")
        self.assertEqual(req, ("bitaxe", "status"))

        cleaned2, req2 = nostr_bot.extract_need_plugin("Just plain text")
        self.assertEqual(cleaned2, "Just plain text")
        self.assertIsNone(req2)

        self.assertEqual(nostr_bot.format_plugins_for_agent_context(()), "")
        spec = plugin_runner.PluginSpec(
            name="bitaxe",
            triggers=("bitaxe", "/bitaxe"),
            command=("/bin/true",),
            totp_subcommands=("restart",),
            commands=(
                plugin_runner.PluginCommandSpec("{trigger} [status]", "Show live stats"),
                plugin_runner.PluginCommandSpec("{trigger} restart", "Restart miner", True),
            ),
        )
        ctx = nostr_bot.format_plugins_for_agent_context((spec,))
        self.assertIn("[[NEED_PLUGIN:", ctx)
        self.assertIn("bitaxe [status]", ctx)
        self.assertIn("bitaxe restart", ctx)
        self.assertIn("[2FA]", ctx)

    async def test_agent_need_plugin_executes_non_totp_and_gates_totp(self) -> None:
        state_file = self.root / "state.json"
        state_file.write_text("{}", encoding="utf-8")
        echo_plugin = self.root / "echo_plug.py"
        echo_plugin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "print(json.dumps({'response': f\"plugin:{req['trigger']}:{req['args']}:{req['request_id']}\"}))\n",
            encoding="utf-8",
        )
        echo_plugin.chmod(0o755)
        spec = plugin_runner.PluginSpec(
            name="bitaxe",
            triggers=("bitaxe", "/bitaxe"),
            command=(str(echo_plugin),),
            totp_subcommands=("restart",),
        )

        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        owner = self.owner_keys.public_key()
        bot.owner_pubkey = owner.to_hex()
        bot.plugins = (spec,)
        bot.plugin_triggers = {"bitaxe": spec, "/bitaxe": spec}
        bot._sender_locks = {}
        bot._agent_semaphore = nostr_bot.asyncio.Semaphore(2)
        bot._active_runs = {}
        bot._pending_plugin = {}
        bot._pending_admin = {}
        bot._pending_plugin_mgmt = {}
        bot.send_reply = AsyncMock()

        # 1) Non-TOTP plugin invocation via NEED_PLUGIN executes directly
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", True),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("Checking miner.\n[[NEED_PLUGIN: bitaxe status]]", None, None),
            ),
        ):
            await bot.handle_agent_prompt(owner, "how is my miner?", "nip17", request_id="req-plug-1")
        reply = bot.send_reply.await_args.args[1]
        self.assertIn("Checking miner.", reply)
        self.assertIn("plugin:bitaxe:status:req-plug-1", reply)
        self.assertNotIn("NEED_PLUGIN", reply)

        # 2) TOTP-protected subcommand via NEED_PLUGIN queues 2FA without executing
        bot.send_reply.reset_mock()
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", True),
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": "JBSWY3DPEHPK3PXP"}, clear=False),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("Ready to restart.\n[[NEED_PLUGIN: bitaxe restart]]", None, None),
            ),
        ):
            await bot.handle_agent_prompt(owner, "restart my miner", "nip17", request_id="req-plug-2")
        self.assertIn(owner.to_hex(), bot._pending_plugin)
        reply2 = bot.send_reply.await_args.args[1]
        self.assertIn("2FA", reply2)
        self.assertNotIn("plugin:bitaxe:restart", reply2)

        # 3) Chat-only member is denied TOTP plugin via NEED_PLUGIN
        chat_member = nostr_bot.ns.Keys.generate().public_key()
        bot._member = lambda s: {"role": "chat", "revision": "1", "enrolled": False}
        bot._member_can_admin = lambda s: False
        bot._member_profile = lambda s: "chat"
        bot.send_reply.reset_mock()
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", True),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("Trying restart.\n[[NEED_PLUGIN: bitaxe restart]]", None, None),
            ),
        ):
            await bot.handle_agent_prompt(chat_member, "restart miner", "nip17", request_id="req-plug-3")
        reply3 = bot.send_reply.await_args.args[1]
        self.assertIn("🔒", reply3)
        self.assertNotIn("plugin:bitaxe:restart", reply3)

        # 4) Unknown plugin and disabled flag fail closed
        bot.send_reply.reset_mock()
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", True),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("Hello.\n[[NEED_PLUGIN: unknown_tool do]]", None, None),
            ),
        ):
            await bot.handle_agent_prompt(owner, "do unknown", "nip17", request_id="req-plug-4")
        reply4 = bot.send_reply.await_args.args[1]
        self.assertIn("Hello.", reply4)
        self.assertNotIn("NEED_PLUGIN", reply4)
        self.assertNotIn("plugin:", reply4)

        bot.send_reply.reset_mock()
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", False),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("Plain.\n[[NEED_PLUGIN: bitaxe status]]", None, None),
            ),
        ):
            await bot.handle_agent_prompt(owner, "status", "nip17", request_id="req-plug-5")
        reply5 = bot.send_reply.await_args.args[1]
        self.assertIn("Plain.", reply5)
        self.assertNotIn("plugin:bitaxe:status", reply5)

        # 5) Revoked member during agent run is blocked before non-TOTP NEED_PLUGIN runs
        bot.send_reply.reset_mock()
        revoked = {"active": True}
        bot._member = lambda s: ({"role": "chat", "revision": "1", "enrolled": False} if revoked["active"] else None)

        def revoke_mid_run(prompt, conv_id, **kwargs):
            revoked["active"] = False
            return "Running.\n[[NEED_PLUGIN: bitaxe status]]", None, None

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
            patch.object(nostr_bot, "AGENT_PLUGIN_TOOLS", True),
            patch.object(nostr_bot, "run_agent_sync", side_effect=revoke_mid_run),
        ):
            await bot.handle_agent_prompt(chat_member, "status", "nip17", request_id="req-plug-6")
        reply6 = bot.send_reply.await_args.args[1]
        self.assertIn("🔒", reply6)
        self.assertNotIn("plugin:bitaxe:status", reply6)


if __name__ == "__main__":
    unittest.main()
