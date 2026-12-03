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


if __name__ == "__main__":
    unittest.main()
