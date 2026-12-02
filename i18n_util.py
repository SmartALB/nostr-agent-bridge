#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Lightweight JSON-catalog i18n helper for nostr-agent-bridge (stdlib only)."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any


I18N_DIR = Path(__file__).resolve().parent / "i18n"
DEFAULT_LANGUAGE = "en"


def normalize_language(raw: str | None) -> str:
    if not raw:
        return DEFAULT_LANGUAGE
    cleaned = raw.strip().replace("_", "-").casefold()
    if not cleaned:
        return DEFAULT_LANGUAGE
    return cleaned.split(".", 1)[0].split("-", 1)[0] or DEFAULT_LANGUAGE


def available_languages(i18n_dir: Path = I18N_DIR) -> list[str]:
    if not i18n_dir.is_dir():
        return [DEFAULT_LANGUAGE]
    langs = sorted(p.stem.casefold() for p in i18n_dir.glob("*.json") if p.is_file())
    return langs or [DEFAULT_LANGUAGE]


@lru_cache(maxsize=16)
def _load_catalog(lang: str, i18n_dir: str) -> dict[str, str]:
    path = Path(i18n_dir) / f"{lang}.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}


def current_language() -> str:
    return normalize_language(os.environ.get("NOSTR_LANGUAGE", DEFAULT_LANGUAGE))


def t(key: str, *, lang: str | None = None, i18n_dir: Path = I18N_DIR, **kwargs: Any) -> str:
    """Translate key for the active language, falling back to English and then the key."""
    resolved_lang = normalize_language(lang) if lang is not None else current_language()
    dir_str = str(i18n_dir)
    template = _load_catalog(resolved_lang, dir_str).get(key)
    if template is None and resolved_lang != DEFAULT_LANGUAGE:
        template = _load_catalog(DEFAULT_LANGUAGE, dir_str).get(key)
    if template is None:
        return key
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError):
        return template
