import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import nostr_bot


class GenericCommandBackendTests(unittest.TestCase):
    def test_json_stdin_protocol_and_environment_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "backend.py"
            script.write_text(
                textwrap.dedent(
                    """
                    import json
                    import os
                    import sys

                    request = json.load(sys.stdin)
                    json.dump({
                        "response": ("leaked" if "SHOULD_NOT_REACH_BACKEND" in os.environ
                                     else "ok:" + request["model"]),
                        "conversation_id": "next",
                    }, sys.stdout)
                    """
                ),
                encoding="utf-8",
            )
            with (
                patch.object(nostr_bot, "AGENT_COMMAND", f"{sys.executable} {script}"),
                patch.object(nostr_bot, "AGENT_WORKDIR", tmp),
                patch.dict(os.environ, {"SHOULD_NOT_REACH_BACKEND": "secret"}),
            ):
                response, conversation, error = nostr_bot.run_command_backend_sync(
                    "hello",
                    "previous",
                    model="balanced",
                    request_id="request-1",
                )
            self.assertEqual((response, conversation, error), ("ok:balanced", "next", None))

    def test_nonzero_exit_is_an_error(self) -> None:
        with (
            patch.object(
                nostr_bot,
                "AGENT_COMMAND",
                f"{sys.executable} -c 'import sys; sys.stderr.write(\"failed\"); sys.exit(7)'",
            ),
            patch.object(nostr_bot, "AGENT_WORKDIR", str(Path.cwd())),
        ):
            _, _, error = nostr_bot.run_command_backend_sync("hello")
        self.assertEqual(error, "failed")


class EarlyEnvironmentLoadingTests(unittest.TestCase):
    def test_environment_file_is_loaded_before_wol_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "env"
            env_file.write_text(
                "NOSTR_NIP17_ONLY=0\n"
                "DESKTOP_MAC=02:00:00:00:00:01\n"
                "NOSTR_ENABLE_WOL=1\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "NOSTR_BOT_ENV_FILE": str(env_file),
                "PYTHONPATH": str(Path(__file__).parent),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import json, nostr_bot; "
                        "print(json.dumps([nostr_bot.NIP17_ONLY, nostr_bot.DEFAULT_MAC, "
                        "nostr_bot.ENABLE_WOL]))"
                    ),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
        self.assertEqual(json.loads(proc.stdout), [False, "02:00:00:00:00:01", True])


if __name__ == "__main__":
    unittest.main()
