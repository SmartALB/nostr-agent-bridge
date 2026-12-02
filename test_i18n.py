# SPDX-License-Identifier: AGPL-3.0-only
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import i18n_util


ROOT = Path(__file__).resolve().parent
I18N_DIR = ROOT / "i18n"


class I18nTests(unittest.TestCase):
    def test_en_and_de_catalogs_have_identical_keys(self) -> None:
        en = json.loads((I18N_DIR / "en.json").read_text(encoding="utf-8"))
        de = json.loads((I18N_DIR / "de.json").read_text(encoding="utf-8"))
        self.assertEqual(set(en.keys()), set(de.keys()))
        self.assertGreaterEqual(len(en), 20)

    def test_language_resolution_and_fallback(self) -> None:
        self.assertEqual(i18n_util.normalize_language("de_DE.UTF-8"), "de")
        self.assertEqual(i18n_util.normalize_language("en-US"), "en")
        self.assertEqual(i18n_util.normalize_language(""), "en")
        self.assertIn("en", i18n_util.available_languages())
        self.assertIn("de", i18n_util.available_languages())

        with patch.dict(os.environ, {"NOSTR_LANGUAGE": "de"}, clear=False):
            self.assertIn("Plugin-Befehle", i18n_util.t("plugins.help"))
        with patch.dict(os.environ, {"NOSTR_LANGUAGE": "en"}, clear=False):
            self.assertIn("Plugin commands", i18n_util.t("plugins.help"))
        # Unknown language falls back to English
        with patch.dict(os.environ, {"NOSTR_LANGUAGE": "fr"}, clear=False):
            self.assertIn("Plugin commands", i18n_util.t("plugins.help"))


if __name__ == "__main__":
    unittest.main()
