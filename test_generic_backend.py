import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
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

    def test_timeout_kills_backend_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            script = Path(tmp) / "backend.py"
            script.write_text(
                textwrap.dedent(
                    f"""
                    import pathlib
                    import subprocess
                    import sys
                    import time

                    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                    pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )

            _, _, _, timed_out = nostr_bot._run_process_group(
                [sys.executable, str(script)],
                input_text="",
                cwd=tmp,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", tmp),
                },
                timeout=0.5,
            )

            self.assertTrue(timed_out)
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                stat_file = Path(f"/proc/{child_pid}/stat")
                try:
                    stat_text = stat_file.read_text(encoding="utf-8")
                except (FileNotFoundError, ProcessLookupError):
                    break
                if stat_text.split()[2] == "Z":
                    break
                time.sleep(0.02)
            else:
                self.fail("Backend child process survived the process-group timeout")

    def test_configured_timeout_is_used_without_hidden_grace_period(self) -> None:
        with (
            patch.object(nostr_bot, "AGENT_COMMAND", sys.executable),
            patch.object(nostr_bot, "AGENT_WORKDIR", str(Path.cwd())),
            patch.object(nostr_bot, "AGENT_TIMEOUT_SECONDS", 37),
            patch.object(
                nostr_bot,
                "_run_process_group",
                return_value=(
                    0,
                    '{"response":"ok","conversation_id":null}',
                    "",
                    False,
                ),
            ) as run_process,
        ):
            response, _, error = nostr_bot.run_command_backend_sync("hello")

        self.assertEqual((response, error), ("ok", None))
        self.assertEqual(run_process.call_args.kwargs["timeout"], 37)


class EarlyEnvironmentLoadingTests(unittest.TestCase):
    def test_environment_file_is_loaded_before_runtime_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "env"
            env_file.write_text(
                "NOSTR_NIP17_ONLY=0\n"
                "AGENT_TIMEOUT_SECONDS=77\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "NOSTR_BOT_ENV_FILE": str(env_file),
                "PYTHONPATH": str(Path(__file__).parent),
            }
            # Importing nostr_bot in this test process can load the operator's
            # real config into os.environ. Test file loading, not the documented
            # precedence of an already-exported runtime setting.
            env.pop("NOSTR_NIP17_ONLY", None)
            env.pop("AGENT_TIMEOUT_SECONDS", None)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import json, nostr_bot; "
                        "print(json.dumps([nostr_bot.NIP17_ONLY, "
                        "nostr_bot.AGENT_TIMEOUT_SECONDS]))"
                    ),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
        self.assertEqual(json.loads(proc.stdout), [False, 77])


if __name__ == "__main__":
    unittest.main()
