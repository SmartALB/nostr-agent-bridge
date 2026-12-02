import importlib.util
import hashlib
import ipaddress
import json
import os
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


CONTROL_PATH = Path(__file__).with_name("libexec") / "localsend_control.py"
if not CONTROL_PATH.exists():
    CONTROL_PATH = Path("/usr/local/libexec/nostr-localsend-control")
LOADER = SourceFileLoader("localsend_control", str(CONTROL_PATH))
SPEC = importlib.util.spec_from_loader("localsend_control", LOADER)
assert SPEC and SPEC.loader
control = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(control)


class LocalSendControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.outbox = root / "outbox"
        self.runtime = root / "runtime"
        self.registry = root / "devices.json"
        self.outbox.mkdir()
        self.runtime.mkdir()
        self.registry.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "devices": {
                        "phone": {
                            "display_name": "Test Phone",
                            "fingerprint": "A" * 64,
                            "lan_ips": ["192.0.2.65"],
                            "tailscale_hostname": "example-phone",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.patches = [
            patch.object(control, "OUTBOX", self.outbox),
            patch.object(control, "RUNTIME_DIR", self.runtime),
            patch.object(control, "LOCK_FILE", self.runtime / "send.lock"),
            patch.object(control, "REGISTRY", self.registry),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_registry_requires_valid_fingerprint(self) -> None:
        self.assertEqual(control.load_registry()["phone"]["fingerprint"], "A" * 64)
        data = json.loads(self.registry.read_text(encoding="utf-8"))
        data["devices"]["phone"]["fingerprint"] = "not-a-fingerprint"
        self.registry.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(control.ControlError):
            control.load_registry()

    def test_registry_rejects_non_object_json(self) -> None:
        for value in (None, [], "devices"):
            self.registry.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaises(control.ControlError):
                control.load_registry()

    def test_registry_rejects_unaddressable_keys(self) -> None:
        data = json.loads(self.registry.read_text(encoding="utf-8"))
        item = data["devices"].pop("phone")
        for invalid in ("living room", "UPPER", "-leading", ""):
            data["devices"] = {invalid: item}
            self.registry.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(control.ControlError):
                control.load_registry()

    def test_symlink_and_path_traversal_are_rejected(self) -> None:
        real = self.outbox / "real.txt"
        real.write_text("ok", encoding="utf-8")
        (self.outbox / "link.txt").symlink_to(real)
        for name in ("../real.txt", "/etc/passwd", ".hidden", "link.txt"):
            with self.assertRaises(control.ControlError):
                control.open_outbox_file(name)

    def test_staging_rejects_path_replacement_after_open(self) -> None:
        source = self.outbox / "report.txt"
        source.write_text("trusted", encoding="utf-8")
        original_open = control.open_outbox_file

        def open_then_replace(name: str):
            opened = original_open(name)
            source.rename(self.outbox / "moved.txt")
            source.symlink_to("/etc/hostname")
            return opened

        with patch.object(control, "open_outbox_file", side_effect=open_then_replace):
            try:
                staged, temp = control.stage_file("report.txt")
            except control.ControlError:
                # Some filesystems update ctime for the rename and are
                # rejected by the post-copy inode check.
                return
        try:
            # Filesystems that keep the inode metadata stable still copy from
            # the already opened descriptor, never from the replacement link.
            self.assertEqual(staged.read_text(encoding="utf-8"), "trusted")
        finally:
            temp.cleanup()

    def test_verified_staging_is_bound_to_expected_content_hash(self) -> None:
        source = self.outbox / "image.jpg"
        source.write_bytes(b"validated image")
        expected = hashlib.sha256(b"validated image").hexdigest()
        staged, temp = control.stage_file("image.jpg", expected)
        try:
            self.assertEqual(staged.read_bytes(), b"validated image")
        finally:
            temp.cleanup()
        source.write_bytes(b"replacement image")
        with self.assertRaises(control.ControlError):
            control.stage_file("image.jpg", expected)

    def test_lan_identity_mismatch_falls_back_to_tailscale(self) -> None:
        (self.outbox / "report.txt").write_text("test", encoding="utf-8")
        unavailable = control.subprocess.CompletedProcess(
            [],
            1,
            'Discovering destination pinned fingerprint AAAAAA… at 192.0.2.65...',
            "Destination pinned fingerprint was not discovered",
        )
        success = control.subprocess.CompletedProcess([], 0, "sent", "")
        with (
            patch.object(control, "lan_candidates", return_value=["192.0.2.65"]),
            patch.object(control, "tailscale_candidates", return_value=["100.64.0.66"]),
            patch.object(
                control, "try_send", side_effect=[unavailable, success]
            ) as sender,
        ):
            result = control.send_file("phone", "report.txt")
        self.assertIn("Tailscale", result)
        self.assertEqual(
            [call.args[2] for call in sender.call_args_list],
            ["192.0.2.65", "100.64.0.66"],
        )

    def test_send_waits_briefly_for_receiver_to_open(self) -> None:
        (self.outbox / "report.txt").write_text("test", encoding="utf-8")
        success = control.subprocess.CompletedProcess([], 0, "sent", "")
        with (
            patch.object(
                control,
                "lan_candidates",
                side_effect=[[], ["192.0.2.65"]],
            ),
            patch.object(control, "tailscale_candidates", return_value=[]),
            patch.object(control.time, "sleep") as sleeper,
            patch.object(control, "try_send", return_value=success),
        ):
            result = control.send_file("phone", "report.txt")
        sleeper.assert_called_once_with(2)
        self.assertIn("WLAN", result)

    def test_nonlocal_configured_ip_is_not_a_lan_candidate(self) -> None:
        interface = ipaddress.ip_interface("192.0.2.48/24")
        with (
            patch.object(control, "local_ipv4_interfaces", return_value=[interface]),
            patch.object(control, "tcp_open", return_value=False),
        ):
            candidates = control.lan_candidates(
                ["10.0.0.5", "127.0.0.1", "169.254.1.2", "192.0.2.48"]
            )
        self.assertEqual(candidates, [])

    def test_transfer_rejection_is_not_retried_over_tailscale(self) -> None:
        (self.outbox / "report.txt").write_text("test", encoding="utf-8")
        rejected = control.subprocess.CompletedProcess([], 1, "", "Transfer failed")
        with (
            patch.object(control, "lan_candidates", return_value=["192.0.2.65"]),
            patch.object(control, "tailscale_candidates", return_value=["100.64.0.66"]),
            patch.object(control, "try_send", return_value=rejected) as sender,
            self.assertRaises(control.ControlError),
        ):
            control.send_file("phone", "report.txt")
        sender.assert_called_once()

    def test_pinned_cli_target_contains_registered_fingerprint_and_ip(self) -> None:
        completed = control.subprocess.CompletedProcess([], 0, "sent", "")
        with patch.object(control, "run", return_value=completed) as run:
            control.try_send(Path("/tmp/report.txt"), "A" * 64, "100.64.0.66")
        self.assertEqual(
            run.call_args.args[0],
            [
                str(control.CLI),
                "send",
                "--to",
                f"fingerprint:{'A' * 64}@100.64.0.66",
                "/tmp/report.txt",
            ],
        )


if __name__ == "__main__":
    unittest.main()
