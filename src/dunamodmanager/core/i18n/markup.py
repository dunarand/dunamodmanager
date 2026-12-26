"""Pango XML markup-safe string formatting and translation helpers."""

import logging
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

try:
    import gi

    gi.require_version("GLib", "2.0")
    from gi.repository import GLib  # type: ignore[import-untyped, unused-ignore]
except (ImportError, ValueError) as e:
    logger.debug("GLib not available, falling back to pure Python entity escaping: %s", e)
    GLib = None

if TYPE_CHECKING:
    from dunamodmanager.core.i18n.manager import I18nManager


def sanitize_display_text(val: Any) -> str:
    """Convert any value to displayable text without C-string NUL truncation."""
    if val is None:
        return ""
    return str(val).replace("\x00", "\ufffd")


def safe_markup_escape(val: Any) -> str:
    """Safely converts any value to string and escapes Pango/XML markup entities."""
    if val is None:
        return ""
    clean = sanitize_display_text(val)
    if GLib is not None:
        return str(GLib.markup_escape_text(clean))
    # Defensive fallback if GLib is not available
    return (
        clean.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("'", "&apos;")
        .replace('"', "&quot;")
    )


def translate_markup(
    key: str,
    default: str | None = None,
    manager: "I18nManager | None" = None,
    **kwargs: Any,
) -> str:
    """Translates a key and interpolates variables safely into Pango markup.

    All keyword argument values are escaped via safe_markup_escape() to prevent
    Pango XML parse errors. Replaces HTML <code> tags with Pango <tt>.
    """
    from dunamodmanager.core.i18n import _default_manager

    mgr = manager or _default_manager

    count = kwargs.get("count")
    if count is None and "n" in kwargs:
        count = kwargs["n"]
        kwargs["count"] = count
    elif count is not None and "n" not in kwargs:
        kwargs["n"] = count

    raw_template = mgr.get_raw_translation(key, default=default, count=count, markup=True)

    # Sanitize <code> to <tt> for Pango XML compliance
    sanitized = raw_template.replace("<code>", "<tt>").replace("</code>", "</tt>")

    if not kwargs:
        return sanitized

    escaped_kwargs = {k: safe_markup_escape(v) for k, v in kwargs.items()}
    try:
        formatted = sanitized.format(**escaped_kwargs)
    except (KeyError, ValueError, IndexError) as exc:
        logger.debug("Markup translation format error for key '%s': %s", key, exc)
        formatted = sanitized

    # Crash guard: validate markup parsing if Pango is available.
    # Prevents invalid XML in translation catalogs from crashing the GTK loop.
    try:
        from gi.repository import Pango  # type: ignore[import-untyped, unused-ignore]

        Pango.parse_markup(formatted, -1, "\0")
    except (ImportError, ValueError, AttributeError) as exc:
        logger.debug("Pango not available in environment: %s", exc)
    except Exception as exc:
        logger.warning(
            "Invalid Pango markup in translation key '%s' (%s). "
            "Falling back to escaped plain text.",
            key,
            exc,
        )
        return safe_markup_escape(formatted)

    return formatted


__all__ = [
    "safe_markup_escape",
    "sanitize_display_text",
    "translate_markup",
]
