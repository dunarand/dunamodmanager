"""Internationalization (i18n) translation engine and manager."""

import json
import logging
import threading
from pathlib import Path
from typing import Any

from dunamodmanager.core.i18n.plurals import get_plural_category

logger = logging.getLogger(__name__)

DEFAULT_LOCALE = "en-US"

LOCALE_DISPLAY_NAMES: dict[str, str] = {
    "en-US": "English (US)",
    "en-GB": "English (UK)",
    "de-DE": "Deutsch",
    "fr-FR": "Français",
    "es-ES": "Español",
    "es-419": "Español (Latinoamérica)",
    "it-IT": "Italiano",
    "ja-JP": "日本語",
    "ko-KR": "한국어",
    "pl-PL": "Polski",
    "pt-BR": "Português (Brasil)",
    "pt-PT": "Português (Portugal)",
    "ru-RU": "Русский",
    "uk-UA": "Українська",
    "tr-TR": "Türkçe",
    "nl-NL": "Nederlands",
    "cs-CZ": "Čeština",
    "sk-SK": "Slovenčina",
    "hu-HU": "Magyar",
    "ro-RO": "Română",
    "sv-SE": "Svenska",
    "da-DK": "Dansk",
    "fi-FI": "Suomi",
    "nb-NO": "Norsk (Bokmål)",
    "el-GR": "Ελληνικά",
    "bg-BG": "Български",
    "vi-VN": "Tiếng Việt",
    "id-ID": "Bahasa Indonesia",
    "th-TH": "ไทย",
    "ar-SA": "العربية",
    "he-IL": "עברית",
    "hi-IN": "हिन्दी",
    "zh-CN": "简体中文",
    "zh-TW": "繁體中文",
}


def get_locale_display_name(locale_code: str) -> str:
    """Return human-readable native language name for a locale code."""
    return LOCALE_DISPLAY_NAMES.get(locale_code, locale_code)


class I18nManager:
    """Thread-safe translation manager with fallback resolution and pluralization."""

    def __init__(
        self,
        translations_dir: Path | None = None,
        default_locale: str = DEFAULT_LOCALE,
    ) -> None:
        if translations_dir is not None:
            self._translations_dir = Path(translations_dir)
        else:
            self._translations_dir = Path(__file__).resolve().parent.parent.parent / "translations"
        self._default_locale = default_locale
        self._current_locale = default_locale
        self._cache: dict[str, tuple[dict[str, Any], ...]] = {}
        self._lock = threading.RLock()

    @property
    def translations_dir(self) -> Path:
        return self._translations_dir

    def set_locale(self, locale_code: str) -> None:
        """Switch active locale and preload its translation catalog."""
        with self._lock:
            self._current_locale = locale_code
            self._load_locale_locked(locale_code)

    def get_locale(self) -> str:
        """Return currently active locale code."""
        with self._lock:
            return self._current_locale

    def get_available_locales(self) -> list[str]:
        """Discover and return all available locale codes based on JSON files."""
        with self._lock:
            if not self._translations_dir.exists():
                return [self._default_locale]
            locales = [
                p.stem
                for p in self._translations_dir.glob("*.json")
                if p.is_file() and not p.name.startswith(".")
            ]
            if self._default_locale not in locales:
                locales.append(self._default_locale)
            return sorted(set(locales))

    def clear_cache(self) -> None:
        """Clear cached translation catalogs."""
        with self._lock:
            self._cache.clear()

    def _load_locale_locked(self, locale: str) -> tuple[dict[str, Any], ...]:
        """Load the application and game plugin catalogs together (must hold _lock)."""
        if locale not in self._cache:
            filename = f"{locale}.json"
            self._cache[locale] = (
                self._read_catalog(self._translations_dir / filename),
                self._read_catalog(self._translations_dir / "game_plugins" / filename),
            )
        return self._cache[locale]

    def _read_catalog(self, catalog_path: Path) -> dict[str, Any]:
        if not catalog_path.is_file():
            logger.debug("Translation catalog not found: %s", catalog_path)
            return {}

        try:
            with open(catalog_path, encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
                logger.warning("Invalid translation catalog format in %s: not a dict", catalog_path)
        except Exception as exc:
            logger.warning("Failed to load translation catalog %s: %s", catalog_path, exc)

        return {}

    def _lookup_locale_locked(self, locale: str, key: str) -> Any:
        for catalog in self._load_locale_locked(locale):
            value = self._traverse_key(catalog, key)
            if value is not None:
                return value
        return None

    def _traverse_key(self, catalog: dict[str, Any], key: str) -> Any:
        """Traverse nested dictionary using dot-separated key notation."""
        parts = key.split(".")
        current: Any = catalog
        for part in parts:
            if not isinstance(current, dict):
                return None
            if part not in current:
                return None
            current = current[part]
        return current

    def _resolve_plural(self, value: Any, count: int | float | None) -> Any:
        """Resolve plural variant from a dictionary if applicable."""
        if not isinstance(value, dict):
            return value

        cldr_keys = {"zero", "one", "two", "few", "many", "other"}
        if not any(k in value for k in cldr_keys):
            return value

        if count is None:
            return value.get("other", value.get("one", str(value)))

        # Pragmatic explicit zero override
        if count == 0 and "zero" in value:
            return value["zero"]

        category = get_plural_category(self._current_locale, count)
        if category in value:
            return value[category]
        return value.get("other", value.get("one", str(value)))

    def get_raw_translation(
        self,
        key: str,
        default: str | None = None,
        count: int | float | None = None,
    ) -> str:
        """Resolve raw translation string or template with fallback hierarchy."""
        with self._lock:
            # 1. Look up in active locale
            raw = self._lookup_locale_locked(self._current_locale, key)

            # 2. Fallback to default locale (en-US) if unresolved
            if raw is None and self._current_locale != self._default_locale:
                raw = self._lookup_locale_locked(self._default_locale, key)

            # 3. Apply default argument fallback or key string
            if raw is None:
                raw = default if default is not None else key

            # 4. Resolve pluralization if raw is a plural dict
            raw = self._resolve_plural(raw, count)

            if isinstance(raw, str):
                return raw
            return str(raw)

    def translate(
        self,
        key: str,
        default: str | None = None,
        **kwargs: Any,
    ) -> str:
        """Translate a key with fallback hierarchy, pluralization, and string formatting."""
        count = kwargs.get("count")
        if count is None and "n" in kwargs:
            count = kwargs["n"]
            kwargs["count"] = count
        elif count is not None and "n" not in kwargs:
            kwargs["n"] = count

        template = self.get_raw_translation(key, default=default, count=count)

        if not kwargs:
            return template

        try:
            return template.format(**kwargs)
        except (KeyError, ValueError, IndexError) as exc:
            logger.debug("Translation formatting failed for key '%s': %s", key, exc)
            return template

    def translate_plural(
        self,
        key: str,
        count: int | float,
        default: str | None = None,
        **kwargs: Any,
    ) -> str:
        """Translate a count-dependent plural string with CLDR evaluation for the active locale."""
        kwargs["count"] = count
        if "n" not in kwargs:
            kwargs["n"] = count
        return self.translate(key, default=default, **kwargs)


__all__ = [
    "DEFAULT_LOCALE",
    "I18nManager",
]
