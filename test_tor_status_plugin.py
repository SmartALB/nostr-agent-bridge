#!/usr/bin/env python3
"""Unit tests for the read-only plugins/tor-status plugin."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import secrets
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import plugin_runner


ROOT = Path(__file__).resolve().parent
PLUGIN_DIR = ROOT / "plugins" / "tor-status"
PLUGIN_SCRIPT = PLUGIN_DIR / "tor_status.py"


def _load_tor_module():
    spec = importlib.util.spec_from_file_location("tor_status_plugin", PLUGIN_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _MockTorControlServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, cookie_path: Path, cookie_bytes: bytes) -> None:
        self.cookie_path = cookie_path
        self.cookie_bytes = cookie_bytes
        self.info_map = {
            "version": "0.4.8.12",
            "status/bootstrap-phase": 'NOTICE BOOTSTRAP PROGRESS=100 TAG=done SUMMARY="Done"',
            "uptime": "7385",
            "network-liveness": "up",
            "traffic/read": "10485760",
            "traffic/written": "5242880",
            "circuit-status": (
                "12 BUILT $AAA~GuardOne,$BBB~MidTwo,$CCC~ExitThree PURPOSE=GENERAL\n"
                "15 BUILT $AAA~GuardOne,$DDD~RendNode PURPOSE=HS_SERVICE_REND\n"
                "18 EXTENDED $AAA~GuardOne PURPOSE=GENERAL"
            ),
            "stream-status": (
                "41 SUCCEEDED 12 example.com:443\n"
                "42 SUCCEEDED 15 abcdefgh234567234567234567234567234567234567234567234567.onion:80"
            ),
            "orconn-status": (
                "$AAA~GuardOne CONNECTED\n"
                "$EEE~RelayTwo CONNECTED\n"
                "$FFF~ClosedPeer CLOSED"
            ),
        }
        super().__init__(("127.0.0.1", 0), _MockTorHandler)


class _MockTorHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: _MockTorControlServer = self.server  # type: ignore[assignment]
        authenticated = False
        server_nonce = b""
        client_nonce = b""
        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            line = raw.decode("utf-8").strip()
            if line.startswith("PROTOCOLINFO"):
                self.wfile.write(
                    (
                        "250-PROTOCOLINFO 1\r\n"
                        f'250-AUTH METHODS=SAFECOOKIE,COOKIE COOKIEFILE="{server.cookie_path}"\r\n'
                        "250 OK\r\n"
                    ).encode("utf-8")
                )
            elif line.startswith("AUTHCHALLENGE SAFECOOKIE "):
                client_nonce = bytes.fromhex(line.split()[2])
                server_nonce = secrets.token_bytes(32)
                srv_hash = hmac.new(
                    b"Tor safe cookie authentication server-to-controller hash",
                    server.cookie_bytes + client_nonce + server_nonce,
                    hashlib.sha256,
                ).hexdigest().upper()
                self.wfile.write(
                    f"250 AUTHCHALLENGE SERVERHASH={srv_hash} SERVERNONCE={server_nonce.hex().upper()}\r\n".encode(
                        "ascii"
                    )
                )
            elif line.startswith("AUTHENTICATE "):
                client_hash = line.split()[1].upper()
                expected = hmac.new(
                    b"Tor safe cookie authentication controller-to-server hash",
                    server.cookie_bytes + client_nonce + server_nonce,
                    hashlib.sha256,
                ).hexdigest().upper()
                if hmac.compare_digest(client_hash, expected):
                    authenticated = True
                    self.wfile.write(b"250 OK\r\n")
                else:
                    self.wfile.write(b"515 Authentication failed\r\n")
            elif line.startswith("GETINFO "):
                if not authenticated:
                    self.wfile.write(b"514 Authentication required\r\n")
                    continue
                key = line.split()[1]
                val = server.info_map.get(key, "")
                if "\n" in val:
                    self.wfile.write(f"250+{key}=\r\n".encode("utf-8"))
                    for subline in val.splitlines():
                        self.wfile.write(f"{subline}\r\n".encode("utf-8"))
                    self.wfile.write(b".\r\n250 OK\r\n")
                else:
                    self.wfile.write(f"250-{key}={val}\r\n250 OK\r\n".encode("utf-8"))
            elif line == "QUIT":
                self.wfile.write(b"250 closing connection\r\n")
                break
            else:
                self.wfile.write(b"510 Unrecognized command\r\n")


class TorStatusPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cookie_bytes = secrets.token_bytes(32)
        self.cookie_path = Path(self.tmpdir.name) / "control.authcookie"
        self.cookie_path.write_bytes(self.cookie_bytes)
        self.server = _MockTorControlServer(self.cookie_path, self.cookie_bytes)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def _run_plugin(self, plugin_args: str, extra_cli: list[str] | None = None) -> dict:
        cmd = [sys.executable, str(PLUGIN_SCRIPT), "--host", "127.0.0.1", "--port", str(self.port)]
        if extra_cli:
            cmd.extend(extra_cli)
        payload = {
            "protocol_version": 1,
            "plugin": "tor-status",
            "trigger": "tor",
            "args": plugin_args,
            "request_id": "test-tor-1",
            "admin_approved": False,
        }
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_manifest_is_discoverable(self) -> None:
        discovered = plugin_runner.discover_installed_plugins([ROOT / "plugins"])
        self.assertIn("tor-status", discovered)
        manifest = discovered["tor-status"]
        self.assertFalse(manifest["requires_totp"])
        self.assertIn("tor", manifest["triggers"])

    def test_status_circuits_streams_and_peers(self) -> None:
        res_status = self._run_plugin("status")
        text = res_status["response"]
        self.assertIn("Tor 0.4.8.12", text)
        self.assertIn("100%", text)
        self.assertIn("2 built (3 total)", text)
        self.assertIn("2 open", text)
        self.assertIn("2 connected (3 total)", text)
        self.assertIn("10.0 MiB", text)

        res_circ = self._run_plugin("circuits")
        self.assertIn("GuardOne → MidTwo → ExitThree", res_circ["response"])
        self.assertIn("HS_SERVICE_REND", res_circ["response"])

        res_streams = self._run_plugin("streams")
        self.assertIn("example.com:443", res_streams["response"])
        self.assertIn("abcdefgh….onion:80", res_streams["response"])
        # Full v3 onion hostname must never leak into chat output.
        self.assertNotIn("234567234567234567", res_streams["response"])

        res_peers = self._run_plugin("peers")
        self.assertIn("GuardOne", res_peers["response"])
        self.assertIn("RelayTwo", res_peers["response"])
        self.assertNotIn("ClosedPeer", res_peers["response"])

    def test_rejects_non_loopback_host(self) -> None:
        mod = _load_tor_module()
        with self.assertRaises(ValueError):
            mod.validate_loopback_host("192.168.1.10")
        with self.assertRaises(ValueError):
            mod.validate_loopback_host("8.8.8.8")
        self.assertEqual(mod.validate_loopback_host("localhost"), "127.0.0.1")
        self.assertEqual(mod.validate_loopback_host("::1"), "::1")

    def test_missing_cookie_reports_clear_error(self) -> None:
        missing = Path(self.tmpdir.name) / "missing.cookie"
        res = self._run_plugin("status", extra_cli=["--cookie", str(missing)])
        self.assertIn("error", res)
        self.assertIn("Cannot read Tor auth cookie", res["error"])


if __name__ == "__main__":
    unittest.main()
