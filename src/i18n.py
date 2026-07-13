"""
src/i18n.py

Localization service.

Usage:
    from src.i18n import t, LANGUAGES, get_lang_info

    msg  = t(lang, "login_success", name="Alice", interval=30, info="...")
    name = get_lang_info("ko")["lang_name"]   # "한국어"

Supported lang codes: vi  en  zh  ko  ja  fr  th
Default fallback:     vi
"""

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SUPPORTED = ["vi", "en", "zh", "ko", "ja", "fr", "th"]
DEFAULT   = "vi"

# Telegram language_code → our code
_TG_MAP = {
    "vi": "vi",
    "en": "en", "en-us": "en", "en-gb": "en",
    "zh": "zh", "zh-hans": "zh", "zh-hant": "zh",
    "ko": "ko",
    "ja": "ja",
    "fr": "fr",
    "th": "th",
}

_LOCALES_DIR = Path(__file__).parent.parent / "locales"


@lru_cache(maxsize=None)
def _load(lang: str) -> dict:
    path = _LOCALES_DIR / f"{lang}.json"
    if not path.exists():
        log.warning("Locale file missing: %s — falling back to %s", path, DEFAULT)
        path = _LOCALES_DIR / f"{DEFAULT}.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def t(lang: str, key: str, **kwargs: Any) -> str:
    """
    Translate key in the given language, interpolating any **kwargs.
    Falls back to DEFAULT locale if key is missing.
    Falls back to the key itself if completely absent.
    """
    data = _load(lang if lang in SUPPORTED else DEFAULT)
    text = data.get(key)
    if text is None:
        # Try fallback locale
        fallback = _load(DEFAULT)
        text = fallback.get(key, key)
        if text != key:
            log.debug("i18n: key '%s' missing in '%s', used fallback", key, lang)

    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, ValueError) as e:
            log.warning("i18n format error key='%s' lang='%s': %s", key, lang, e)

    return text


def get_lang_info(lang: str) -> dict:
    """Return {'lang_code', 'lang_name', 'lang_flag'} for a language code."""
    data = _load(lang if lang in SUPPORTED else DEFAULT)
    return {
        "lang_code": data.get("lang_code", lang),
        "lang_name": data.get("lang_name", lang),
        "lang_flag": data.get("lang_flag", "🌍"),
    }


def detect_from_telegram(tg_lang_code: str | None) -> str:
    """
    Map a Telegram client language_code (e.g. 'en', 'zh-hans', 'ko')
    to our supported lang code.  Returns DEFAULT if unrecognised.
    """
    if not tg_lang_code:
        return DEFAULT
    normalized = tg_lang_code.lower().strip()
    return _TG_MAP.get(normalized, DEFAULT)


# Pre-built language list for the language picker keyboard
LANGUAGES = [
    {"code": "vi", "flag": "🇻🇳", "name": "Tiếng Việt"},
    {"code": "en", "flag": "🇺🇸", "name": "English"},
    {"code": "zh", "flag": "🇨🇳", "name": "中文"},
    {"code": "ko", "flag": "🇰🇷", "name": "한국어"},
    {"code": "ja", "flag": "🇯🇵", "name": "日本語"},
    {"code": "fr", "flag": "🇫🇷", "name": "Français"},
    {"code": "th", "flag": "🇹🇭", "name": "ไทย"},
]
