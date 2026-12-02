#!/usr/bin/env python3
"""Unit tests for the fixed-command radio controller."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).with_name("libexec")))
import radio_control


def completed(args: list[str], output: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, code, output, "")


class RadioControllerTests(unittest.TestCase):
    def test_sink_is_selected_by_mac_not_display_name(self) -> None:
        def fake_run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if args == ["wpctl", "status"]:
                return completed(args, " ├─ Sinks:\n │  * 42. Wrong Name\n │    66. Anything\n ├─ Sink endpoints:\n")
            if args == ["wpctl", "inspect", "42"]:
                return completed(args, 'node.name = "bluez_output.AA_BB_CC"\n')
            if args == ["wpctl", "inspect", "66"]:
                return completed(args, 'node.name = "bluez_output.02_00_00_00_00_01.1"\n')
            raise AssertionError(args)

        with (
            patch.object(radio_control, "SINK_MAC_TOKEN", "02_00_00_00_00_01"),
            patch.object(radio_control, "run", side_effect=fake_run),
        ):
            self.assertEqual(radio_control.find_speaker_sink(), 66)

    def test_duplicate_display_name_does_not_select_wrong_sink(self) -> None:
        def fake_run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if args == ["wpctl", "status"]:
                return completed(args, " ├─ Sinks:\n │  * 42. Example Speaker\n ├─ Sink endpoints:\n")
            return completed(args, 'node.name = "alsa_output.hdmi"\n')

        with (
            patch.object(radio_control, "SINK_MAC_TOKEN", "02_00_00_00_00_01"),
            patch.object(radio_control, "run", side_effect=fake_run),
        ):
            self.assertIsNone(radio_control.find_speaker_sink())

    def test_prepare_does_not_reset_volume(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return completed(args)

        with (
            patch.object(radio_control, "is_connected", return_value=True),
            patch.object(radio_control, "find_speaker_sink", return_value=66),
            patch.object(radio_control, "run", side_effect=fake_run),
        ):
            radio_control.prepare()
        self.assertIn(["wpctl", "set-default", "66"], calls)
        self.assertFalse(any(call[:2] == ["wpctl", "set-volume"] for call in calls))

    def test_volume_is_capped_at_one_hundred_percent(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[:2] == ["wpctl", "get-volume"]:
                return completed(args, "Volume: 1.00\n")
            return completed(args)

        with (
            patch.object(radio_control, "find_speaker_sink", return_value=66),
            patch.object(radio_control, "run", side_effect=fake_run),
        ):
            self.assertEqual(radio_control.change_volume("5%+"), "🔊 Lautstärke: 100 %")
        self.assertIn(["wpctl", "set-volume", "--limit", "1.0", "66", "5%+"], calls)


if __name__ == "__main__":
    unittest.main()
