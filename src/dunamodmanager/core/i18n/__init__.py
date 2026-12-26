"""Internationalization (i18n) package for dunamodmanager."""

from typing import Any

from dunamodmanager.core.i18n.manager import (
    LOCALE_DISPLAY_NAMES,
    I18nManager,
    get_locale_display_name,
)
from dunamodmanager.core.i18n.markup import safe_markup_escape, translate_markup
from dunamodmanager.core.i18n.owners import Message

_default_manager = I18nManager()


def translate(key: str, default: str | None = None, **kwargs: Any) -> str:
    """Translate a dot-separated translation key with optional interpolation."""
    return _default_manager.translate(key, default=default, **kwargs)


def translate_config_text(value: str | Message) -> str:
    """Resolve an explicit catalog reference while preserving literal plugin text."""
    if isinstance(value, Message):
        return value.render()
    if isinstance(value, str) and value.startswith("i18n:"):
        return translate(value.removeprefix("i18n:"))
    return value


def translate_plural(
    key: str,
    count: int | float | None = None,
    /,
    default: str | None = None,
    **kwargs: Any,
) -> str:
    """Translate a count-dependent plural key with CLDR evaluation for the active locale."""
    effective_count: int | float = count if count is not None else kwargs.pop("count", 0)
    kwargs.pop("count", None)
    return _default_manager.translate_plural(key, count=effective_count, default=default, **kwargs)


# Optional shorthand alias
t = translate


def set_locale(locale_code: str) -> None:
    """Set the application's active translation locale."""
    _default_manager.set_locale(locale_code)


def get_locale() -> str:
    """Get the application's currently active translation locale."""
    return _default_manager.get_locale()


def get_available_locales() -> list[str]:
    """Get all discovered translation locales."""
    return _default_manager.get_available_locales()


__all__ = [
    "LOCALE_DISPLAY_NAMES",
    "I18nManager",
    "Message",
    "_default_manager",
    "get_available_locales",
    "get_locale",
    "get_locale_display_name",
    "safe_markup_escape",
    "set_locale",
    "t",
    "translate",
    "translate_config_text",
    "translate_markup",
    "translate_plural",
]
