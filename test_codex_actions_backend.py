# SPDX-License-Identifier: AGPL-3.0-only
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "examples"))
import action_executor as executor
import codex_actions_backend as actions
sys.path.pop(0)

UNIT = "[Unit]\nDescription=Test\n[Service]\nType=simple\nExecStart=/usr/bin/true\n[Install]\nWantedBy=default.target\n"


class CodexActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.workspace = self.home / "project"
        self.workspace.mkdir()
        self.units = self.home / ".config/systemd/user"
        paths = patch.object(executor, "unit_search_paths", return_value=[self.units])
        paths.start()
        self.addCleanup(paths.stop)

    def plan(self, *ops):
        return {"version": 1, "summary": "Test", "operations": list(ops)}

    def file(self, path="app.py", content="print('test')"):
        return {"op": "write_file", "path": path, "content": content}

    def test_workspace_scope_is_explicit_and_credentials_excluded(self):
        with patch.object(executor.Path, "home", return_value=self.home):
            self.assertEqual(actions.validate_scope(str(self.workspace), ["demo.service"])[1], {"demo.service"})
            for path in (self.home, self.home / ".config", self.home / ".codex",
                         self.home / "Documents", self.home / "Documents/.envs.d"):
                path.mkdir(exist_ok=True, parents=True)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    actions.validate_scope(str(path), [])
            for service in ("*.service", "../a.service", "a@b.service", "--now", "a/b.service"):
                with self.subTest(service=service), self.assertRaises(ValueError):
                    actions.validate_scope(str(self.workspace), [service])
            with self.assertRaises(ValueError):
                actions.validate_scope(str(self.workspace), [], [self.workspace / "custom-bridge-state"])

    def test_atomic_file_write_is_private(self):
        result = actions.execute_plan(self.plan(self.file()), self.workspace, set(), unit_dir=self.units)
        self.assertIn("Wrote app.py", result)
        self.assertEqual((self.workspace / "app.py").read_text(), "print('test')")
        self.assertEqual((self.workspace / "app.py").stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.units.exists())

    def test_entire_plan_is_validated_before_any_write(self):
        for bad in (
            self.file("../escape"), self.file("/absolute"), self.file("missing/subfile"),
            {"op": "service", "unit": "not-allowed.service", "action": "start"},
            {"op": "shell", "command": "touch /tmp/bad"},
            {"op": ["invalid"]},
            {"op": "service", "unit": "demo.service", "action": ["invalid"]},
        ):
            with self.subTest(op=bad), self.assertRaises((ValueError, OSError)):
                actions.execute_plan(self.plan(self.file(), bad), self.workspace, {"demo.service"}, unit_dir=self.units)
            self.assertFalse((self.workspace / "app.py").exists())

    def test_symlink_targets_and_ancestors_are_rejected(self):
        outside = self.home / "outside"
        outside.mkdir()
        (self.workspace / "link").symlink_to(outside, target_is_directory=True)
        (self.workspace / "file-link").symlink_to(outside / "file")
        for path in ("link/escape", "file-link"):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                actions.execute_plan(self.plan(self.file(path)), self.workspace, set(), unit_dir=self.units)
        self.assertFalse((outside / "escape").exists())

    def test_unit_directives_prevent_aliases_dependencies_and_continuations(self):
        for content in (
            UNIT + "Alias=other.service\n", UNIT.replace("Description=Test", "Requires=other.service"),
            UNIT.replace("Description=Test", "Description=Test\\\nWants=other.service"),
            UNIT.replace("default.target", "other.target"), UNIT.replace("/usr/bin/true", "-/usr/bin/true"),
            UNIT.replace("[Service]", "[Socket]"),
        ):
            with self.subTest(content=content), self.assertRaises(ValueError):
                actions.validate_unit(content)
        actions.validate_unit(UNIT)

    def test_units_verified_before_install_then_reload_and_allowlisted_start(self):
        ops = self.plan(
            self.file(),
            {"op": "install_user_service", "unit": "demo.service", "content": UNIT},
            {"op": "service", "unit": "demo.service", "action": "start"},
        )
        with patch.object(executor, "service_environment", return_value={"HOME": str(self.home)}), patch.object(
            executor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name
        ), patch.object(executor, "systemd_command", return_value="") as run:
            actions.execute_plan(ops, self.workspace, {"demo.service"}, unit_dir=self.units)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][:4], ["/usr/bin/systemd-analyze", "--user", "--generators=no", "verify"])
        self.assertEqual(commands[1], ["/usr/bin/systemctl", "--user", "daemon-reload"])
        self.assertEqual(commands[2], ["/usr/bin/systemctl", "--user", "start", "demo.service"])
        self.assertEqual((self.units / "demo.service").read_text(), UNIT)

    def test_failed_verification_never_writes_or_starts(self):
        with patch.object(executor, "service_environment", return_value={}), patch.object(
            executor.shutil, "which", return_value="/usr/bin/test"
        ), patch.object(executor, "systemd_command", side_effect=ValueError("Invalid unit")), self.assertRaises(ValueError):
            actions.execute_plan(
                self.plan(self.file(), {"op": "install_user_service", "unit": "demo.service", "content": UNIT}),
                self.workspace, {"demo.service"}, unit_dir=self.units,
            )
        self.assertFalse((self.workspace / "app.py").exists())
        self.assertFalse(self.units.exists())

    def test_stop_write_start_preserves_plan_order(self):
        self.units.mkdir(parents=True)
        (self.units / "demo.service").write_text(UNIT)
        events = []
        original_write = executor.write_atomic
        def write(fd, name, content):
            events.append("write:" + name)
            original_write(fd, name, content)
        def command(argv, env, **kwargs):
            events.append(argv[2])
            return ""
        with patch.object(executor, "service_environment", return_value={}), patch.object(
            executor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name
        ), patch.object(executor, "systemd_command", side_effect=command), patch.object(
            executor, "write_atomic", side_effect=write
        ):
            actions.execute_plan(
                self.plan({"op": "service", "unit": "demo.service", "action": "stop"},
                          self.file(),
                          {"op": "service", "unit": "demo.service", "action": "start"}),
                self.workspace, {"demo.service"}, unit_dir=self.units,
            )
        self.assertEqual(events, ["daemon-reload", "stop", "write:app.py", "start"])

    def test_existing_aliases_and_dropins_are_rejected(self):
        self.units.mkdir(parents=True)
        unit = self.units / "demo.service"
        unit.write_text(UNIT + "Alias=other.service\n")
        op = {"op": "service", "unit": "demo.service", "action": "enable"}
        with self.assertRaises(ValueError):
            actions.validate_plan(self.plan(self.file(), op), self.workspace, {"demo.service"}, self.units)
        unit.write_text(UNIT)
        (self.units / "demo.service.d").mkdir()
        with self.assertRaises(ValueError):
            actions.validate_plan(self.plan(op), self.workspace, {"demo.service"}, self.units)
        self.assertFalse((self.workspace / "app.py").exists())

    def test_all_manager_paths_and_prefix_and_type_dropins_are_checked(self):
        other = self.home / "other-units"
        other.mkdir()
        for name in ("service.d", "demo-.service.d", "demo-worker.service.d"):
            directory = other / name
            directory.mkdir()
            with patch.object(executor, "unit_search_paths", return_value=[self.units, other]), self.assertRaises(ValueError):
                actions.validate_effective_units({}, {"demo-worker.service"}, self.units)
            directory.rmdir()
        (other / "demo-worker.service").write_text(UNIT)
        with patch.object(executor, "unit_search_paths", return_value=[self.units, other]), self.assertRaises(ValueError):
            actions.validate_effective_units({}, {"demo-worker.service"}, self.units)

    def test_search_paths_use_structured_manager_property(self):
        result = SimpleNamespace(returncode=0, stdout=json.dumps({"type": "as", "data": [str(self.units)]}))
        # Bypass this fixture's stub to exercise the actual parser function.
        import importlib.util
        spec = importlib.util.spec_from_file_location("actions_property_test", executor.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module.shutil, "which", return_value="/usr/bin/busctl"), patch.object(
            module.subprocess, "run", return_value=result
        ) as run:
            self.assertEqual(module.unit_search_paths({}), [self.units])
        self.assertEqual(run.call_args.args[0][-1], "UnitPath")

    def test_unit_directory_symlink_is_rejected(self):
        self.units.parent.mkdir(parents=True)
        self.units.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            actions.validate_plan(
                self.plan({"op": "install_user_service", "unit": "demo.service", "content": UNIT}),
                self.workspace, {"demo.service"}, self.units,
            )

    def test_only_approved_admin_requests_are_accepted(self):
        valid = {"prompt": "Install demo", "admin_mode": True, "request_id": "task-1"}
        for request in (dict(valid, admin_mode=False), dict(valid, admin_mode=None),
                        dict(valid, request_id=""), dict(valid, model="--unsafe"),
                        dict(valid, conversation_id="old"), dict(valid, prompt="")):
            with self.subTest(request=request), patch.object(
                actions.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode()))
            ), self.assertRaises(ValueError):
                actions.read_request()
        with patch.object(actions.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(valid).encode()))):
            self.assertEqual(actions.read_request(), valid)

    def test_plan_schema_excludes_arbitrary_shell(self):
        variants = actions.PLAN_SCHEMA["properties"]["operations"]["items"]["anyOf"]
        kinds = {v["properties"]["op"]["enum"][0] for v in variants}
        self.assertEqual(kinds, {"list_files", "read_file", "write_file", "install_user_service", "service"})
        self.assertTrue(all(v["additionalProperties"] is False for v in variants))

    def test_final_output_file_ignores_commentary(self):
        plan = self.plan(self.file())
        request = {"prompt": "Write app.py", "admin_mode": True, "request_id": "test-action"}
        def start(command, **kwargs):
            final = Path(command[command.index("--output-last-message") + 1])
            final.write_text(json.dumps(plan))
            output = "\n".join(json.dumps(event) for event in [
                {"type": "item.completed", "item": {"type": "agent_message", "text": "Preparing plan."}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(plan)}},
                {"type": "turn.completed"},
            ])
            return SimpleNamespace(communicate=lambda **kw: (output, ""), returncode=0)
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["actions", "--allow-dir", str(self.workspace)]), patch.object(
            actions, "read_request", return_value=request
        ), patch.object(actions, "validate_scope", return_value=(self.workspace, set())), patch.object(
            actions.codex, "check_backend", return_value="/usr/bin/codex"
        ), patch.object(actions.subprocess, "Popen", side_effect=start), patch.object(sys, "stdout", stdout):
            self.assertEqual(actions.main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["response"], "Wrote app.py")


if __name__ == "__main__":
    unittest.main()
